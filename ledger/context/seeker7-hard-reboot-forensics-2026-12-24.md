# seeker7 hard-reboot forensics — 2026-12-24

Read-only evidence gathering. No configuration changed, nothing installed, no reboot.
Box: AMD Ryzen 9 5900X (Zen 3, family 19h, microcode a201211), RTX 3090 (300.00W limit),
WD_BLACK SN850X 1TB, kernel 7.0.0-44-generic. Journal is persistent (/var/log/journal).

## Verdict up front

The cause class is established by the box itself. At the start of every boot that followed
one of these deaths, the kernel prints the AMD reset-reason register:

    x86/amd: Previous system reset reason [0x08000800]: an uncorrected error caused a
    data fabric sync flood event

accompanied by one machine-check record, always Bank 5, always uncorrected with processor
context corrupt (MCA_STATUS bits VAL+UC+PCC+EN+MISCV; status baa0000000090150 in four
cases, bea0000001000108 in one). A fatal uncorrected CPU machine check triggers a
data-fabric sync flood, which resets the machine instantly — no shutdown sequence, no
panic, no pstore record. That is exactly the observed signature: ordinary log lines, then
silence mid-second, box back ~45s later.

This is not two incidents. It is five sync-flood deaths in eight days, plus one further
abrupt death the register did not annotate. Before 2026-12-16 there is no instance in the
journal (boots -7 through -16, Nov 16–Dec 16: zero MCE records; boot -7's reset reason is
a deliberate software reset via 0xCF9).

## Timeline (all PT)

| Death (last journal line) | Next boot | Reset reason at next boot | GPU at death (dashboard 1-min metrics) |
|---|---|---|---|
| Dec 16 14:42:10 | Dec 16 14:43:07 (-6) | sync flood, MCE CPU 2 Bank 5 baa0…0150 SYND 4d000008 | idle 0%, 52°C, ~43W, load ~0.4 |
| Dec 21 01:06:31 | Dec 21 01:21 (-5) | none recorded, no MCE | idle in last minute (99%/83°C three min earlier), 52°C |
| Dec 21 15:53:12 | Dec 21 15:54:03 (-4) | sync flood, MCE CPU 2 Bank 5 baa0…0150 SYND 4d000020 | idle 0%, 50°C, load 1.0 |
| Dec 21 16:06:47 | Dec 21 16:13 (-3) | none — this end was a CLEAN poweroff (poweroff.target, Journal stopped) | — |
| Dec 22 17:17:02 | Dec 22 17:17:56 (-2) | sync flood, MCE CPU 2 Bank 5 baa0…0150 SYND 4d000010 | idle 0%, 43°C, load ~1.1 |
| Dec 23 20:51:48 | Dec 23 20:52:29 (-1) | sync flood, MCE CPU 14 Bank 5 bea0…0108 ADDR 5d5096 SYND 4d000000 | ~idle 0%, 45°C, load ~1.1 |
| Dec 24 15:21:55 | Dec 24 15:22:42 (0) | sync flood, MCE CPU 14 Bank 5 baa0…0150 SYND 4d000010 | active, 82–84°C, ~300W peaks, load ~5.7 |

Notes:
- The Dec 21 01:06 death is the only abrupt end with no MCE/reset-reason at next boot,
  and the only one with a long gap (~15 min, metrics gap 900s). Consistent with the box
  sitting off / a cold power cycle clearing the deferred record; cause for that one
  specifically is not established. It may or may not be the same fault.
- Boot -4 lived only 12 minutes (15:54–16:06) and was then cleanly powered off — someone
  or something intervened that afternoon; the following boot (-3) is MCE-free, which is
  the control case proving the MCE record is not a every-boot artifact.
- One older, different hardware-error record exists: 2026-08-22, APEI/GHES "System Fatal
  error", Bank 23 (reserved), MC23_STATUS 0xffffffffa200b040. Different bank, different
  reporting path, four months earlier. Noted for completeness; not obviously related.

## Evidence by source

- **Journal tails (boots -2, -1, and -7…-3):** ordinary activity (cron, tailscaled,
  pairing API, 10s gputemps probe) up to the final second, then nothing. No shutdown
  sequence, no error preamble. Death is instantaneous, not a hang.
- **Kernel error priority, boots -6…0:** the only recurring errors are the reset-reason +
  Bank 5 MCE record at boot start (3 lines each in boots -6, -4, -2, -1, 0; zero in -5,
  -3). No NVRM/Xid, no watchdog, no OOM, no hung-task/lockup, no thermal-throttle lines
  in either named boot. (Boot -1 also has USB errors at Dec 24 13:01 — the Mac transfer
  adapter enumerating; unrelated.)
- **pstore:** /sys/fs/pstore empty, no /var/lib/systemd/pstore. Consistent: sync flood
  resets the fabric before any panic path could write a record.
- **rasdaemon / mcelog:** not installed (units inactive, binaries absent). No corrected-
  error trending exists. EDAC: /sys/devices/system/edac/mc has no controllers registered,
  so no ECC counters. Whether the RAM is ECC is not determinable from the OS here.
- **GPU thermal/power (dashboard-metrics-1m.jsonl):** 5 of 6 deaths at idle GPU
  (0% util, 43–52°C, ~43W) and low CPU load. Only Dec 24 died under load (82–84°C,
  within the drivers' 85°C pause envelope, peak recorded 87°C in run logs). GPU heat and
  the 300W power draw do not correlate with the deaths.
- **Disk:** smartctl/nvme-cli not installed; nothing in the journal implicates storage
  (no I/O errors at any death). Not pursued — the MCE signature points at the CPU.
- **CPU config visible from OS:** governor powersave, amd_pstate active. BIOS-level
  settings (PBO, Curve Optimizer, C-state control, idle current) are not readable from
  here and were not probed further (read-only brief).

## Ruled in / out

- **In:** fatal uncorrected machine check, Bank 5, on CPU 2 (three times) and CPU 14
  (twice) — i.e. not one single core; sync-flood reset. Onset Dec 16; five events in
  eight days after at least a month clean.
- **Out:** GPU thermal/power (idle and cool at 5 of 6 deaths), OOM, watchdog, kernel
  panic/hang (instant silence, no pstore, reset-reason register names the cause),
  software-initiated reboot (that writes a different reset reason, seen Dec 4), storage.
- **Not excluded by this evidence:** why the CPU is throwing fatal Bank 5 errors. The
  signature — Zen 3, fatal MCE predominantly at idle/low load, multiple cores, sudden
  onset — matches the widely reported Ryzen 5000 idle-instability class (deep C-state /
  low-voltage droop, aggravated by PBO Curve Optimizer undervolt or "typical current idle"
  power-supply settings). That is a hypothesis fitting the evidence, not a finding: the
  BIOS settings that would confirm or kill it are not visible from the OS. A degrading
  CPU or marginal PSU transient remain possible but explain the idle correlation and the
  MCE bank record less well.

## Cheapest next steps (recommendations only — none taken)

1. **BIOS settings check (Pat, at the console):** PBO / Curve Optimizer values, Global
   C-state Control, Power Supply Idle Control. If Curve Optimizer undervolt is set,
   backing it off (or disabling PBO) is the standard first test for this exact signature.
   Also note AGESA/BIOS version and whether anything changed around Dec 16 — the onset
   date is the sharpest clue available.
2. **Disable deep C-states as a diagnostic** (BIOS, or kernel idle limit): if deaths stop,
   the idle-voltage hypothesis is confirmed in practice.
3. **Install rasdaemon** so corrected errors trend before the next fatal one; currently
   the box records nothing until it dies. (Config change — needs a go-ahead, not done.)
4. **Watch item:** the keeper can grep each boot's reset-reason line; a sync-flood boot is
   now a named, countable event instead of "cause unknown."

Journal persistence is already correct; netconsole/watchdog would add little — the reset
is instantaneous and the reset-reason register already names it after the fact.

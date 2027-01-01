# CHIRP Console Visual — Mathematically Derived Form (Design Slice)

**Status:** Design slice + framebuffer prototype (`freetalon/pairing/chirp_ifs.py`)  
**Scope:** Closes the 2026-12-30 `BOARD.md` §6 INTAKE design slice (*"CHIRP console visual — mathematically derived form"*).  
**Boundary:** Read-path display hearsay only (same boundary as `freetalon/pairing/chirp_derive.py` and `GOSSIP.md`). Never feeds control decisions.

---

## 1. System Choice: Nonlinear Iterated Function System (Fractal Flame)

Pat's direction (2026-12-30): rebuild the fleet console visual on an **Iterated Function System (IFS)**, hybrid fractal, or Kleinian limit set where:
1. Each fleet node is an independent transform/generator with its own anchor and weight.
2. Focal centers sit asymmetrically (no forced carousel or symmetric ring).
3. Adding, removing, or mutating a single node cascades through the entire rendered structure by construction.
4. Inputs are strictly **broadcast-only CHIRP data** (identity, timestamps, cumulative counters — derived locally by `chirp_derive.derive_peer()`), with no central server, nothing static, **stale = gap not zero**, and **packet timing itself as a first-class metric**.

### Why Nonlinear IFS (Fractal Flame, Draves & Reckase 2003) over Pure Kleinian Limit Sets
| Property | Nonlinear IFS (Fractal Flame) | Pure Kleinian (Möbius) Limit Set |
|---|---|---|
| Arbitrary fleet size $N \in [1, 32]$ | **Native:** any $N \ge 1$ contractive maps yield a unique compact attractor by Hutchinson's theorem. | Requires careful Schottky/masking circle disjointness for arbitrary $N$, or the group becomes indiscrete and fills the plane. |
| Global cascade on membership/state change | **Guaranteed:** chaos-game composition $x_{k+1} = F_{i_k}(x_k)$ couples every generator into every orbit. | Guaranteed, but parameter drift easily breaks discreteness. |
| Continuous live metric modulation | **Unconditionally stable** as long as each affine map's spectral norm $\sigma_{\max}(A_i) < 1$ (enforced strictly $\le 0.76$). | Sensitive to small parameter perturbations near parabolic cusps. |
| Asymmetric organic geometry | **Rich:** combining contractive affine maps with bounded nonlinear variations (*Linear, Spherical, Swirl, Horseshoe, Sinusoidal*) produces asymmetric, filamentous, self-similar forms. | Beautiful circles/dust, less expressive across 6+ orthogonal telemetry dimensions. |
| Pure stdlib CPU cost on NUC consoles | **Fast:** 25k–80k chaos-game iterations + log-density tone mapping run in milliseconds in pure Python/C without GPU dependencies. | Comparable per-step cost, higher tuning fragility. |

**Chosen system:** A **Contractive Nonlinear Iterated Function System (Fractal Flame)** with five bounded nonlinear variations (`V0` Linear, `V1` Sinusoidal, `V2` Spherical, `V3` Swirl, `V4` Horseshoe) and log-density gamma tone mapping into an RGB framebuffer.

---

## 2. Exact Node $\to$ Transform Mapping (Broadcast-Only CHIRP)

Each active peer $i$ heard by `ChirpCache` produces a `derived = chirp_derive.derive_peer(entries, now_mono_ms)` dict. `node_to_transform(node_id, derived, phase_s)` maps it to a `NodeTransform`:

$$F_i(x, y) = \sum_{m=0}^{4} v_{i,m}\, V_m\!\left(A_i \begin{bmatrix} x \\ y \end{bmatrix} + \begin{bmatrix} t_{i,x} \\ t_{i,y} \end{bmatrix}\right)$$

where $A_i = R(\theta_i) \cdot \operatorname{diag}(s_{i,x}, s_{i,y}) \cdot \begin{bmatrix} 1 & \kappa_i \\ 0 & 1 \end{bmatrix}$ is strictly contractive ($\|A_i\|_2 < 0.78$).

### 2.1 Identity $\to$ Asymmetric Anchor & Base Symmetry (No Central Server)
- Hash `SHA-256(node_id)` into deterministic unit floats $(u_r, u_\phi, u_\theta, u_h)$:
  - **Asymmetric focal anchor $(t_{i,x}, t_{i,y})$:** placed off-center using a non-uniform golden-ratio radial distribution ($r \in [0.22, 0.78]$, $\phi = 2\pi u_\phi$), so focal centers naturally sit asymmetrically without any coordinator.
  - **Base orientation $\theta_{i,0}$** and **identity hue $h_i$:** derived purely from `node_id` so every node has a recognizable structural signature.

### 2.2 Nothing Static
- Continuous orbital breathing $\Delta\theta_i = 0.18 \sin(0.35\,\text{phase\_s} + 2\pi u_\phi)$ plus subtle packet-count phase advance keeps the attractor alive at idle without artificial noise.

### 2.3 Stale = Gap, Never Zero
- **`stage == "silent"` or `packets == 0`:** `active = False`, `prob = 0.0`. The node's generator is **removed** from the IFS entirely — creating a genuine structural gap that reshapes the remaining fleet's attractor rather than pinning a dead node at `0`.
- **`stage in {"stale", "fading"}`:** generator probability decays smoothly as $\exp(-\text{age\_s} / \tau_{\text{stage}})$ while `active` remains `True` until `silent`.
- **Unknown (`None`) metrics:** `cpu_busy_pct`, `temp.value_c`, `lag_ms`, `jitter_ms`, `drift_ppm`, `dio_bps`, and `ifaces` are NEVER coerced to `0.0`. Missing fields are recorded in `NodeTransform.missing_metrics` and leave their corresponding geometric/variation parameter at its neutral mathematical identity.

### 2.4 Packet Timing as a First-Class Geometric Metric
| CHIRP Derived Metric | Mathematical Parameter | Visual / Structural Effect |
|---|---|---|
| `lag_ms` (median packet lag) | **Swirl** variation weight $v_3$ + shear $\kappa_i$ | Higher network/processing lag twists filaments into vortices around that generator's basin. |
| `jitter_ms` (inter-arrival spread) | **Horseshoe** ($v_4$) + **Sinusoidal** ($v_1$) weights | Timing instability introduces folded ripples across the whole attractor. |
| `seq_gaps["missed"]` | **Spherical** inversion weight $v_2$ | Packet loss inverts local neighborhoods, puncturing smooth curves. |
| `drift_ppm` (clock drift) | Fine rotation offset $\delta\theta_i$ | Sustained clock skew subtly precesses the generator's axis. |
| `cpu_busy_pct` | Contraction scale $s_i \in [0.44, 0.72]$ | Busier nodes expand their basin of attraction while staying strictly contractive. |
| `temp["value_c"]` (when `band != "unknown"`) | Thermal chroma shift (cyan $\to$ amber $\to$ crimson) | Hotter nodes tint the orbits they visit; unknown temp renders neutral slate (never `0 °C`). |
| `svc_frozen is True` | High-contrast warning tint + tight contraction | Frozen serving counters visibly pinch and highlight the affected node's contribution. |

---

## 3. Framebuffer Prototype & Verification

`freetalon/pairing/chirp_ifs.py` implements the full pure-stdlib engine and framebuffer renderer:
- **Log-density Fractal Flame tone mapping:** accumulates hit counts $H(x,y)$ and RGB sums $C(x,y)$ over the chaos game (discarding the first 20 burn-in steps), then maps $\alpha = \log(1 + H) / \log(1 + H_{\max})$ with gamma correction $\alpha^{1/\gamma}$ so delicate filaments and dense focal cores are both legible.
- **Direct output targets:**
  - `FramebufferImage.to_png()` — pure-stdlib PNG (`zlib` + `struct`) for instant review on any screen.
  - `FramebufferImage.to_ppm()` — binary `P6` PPM.
  - `FramebufferImage.to_fbdev_rgb565()` / `to_fbdev_bgra32()` — direct Linux `/dev/fb0` pixel buffers for fleet NUC consoles.
  - `FramebufferImage.to_ansi_halfblock()` — terminal preview using `U+2588` (Uni2-Fixed16 safe) or half-block ANSI.
- **Runnable prototype CLI:**
  ```bash
  python3 -m freetalon.pairing.chirp_ifs --demo --width 320 --height 240 --out-png /tmp/chirp_ifs_demo.png
  ```
- **Next step after Pat's eyes:** wire `chirp_ifs` as a selectable view inside `freetalon/pairing/node_console.py` (using live `ChirpCache.derive_peer` snapshots and `/dev/fb0` or curses rendering) once Pat signs off on the mathematical form.
